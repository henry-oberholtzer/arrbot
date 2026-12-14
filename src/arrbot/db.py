"""Async SQLite persistence for media requests, approvals, and user quotas."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from types import TracebackType
from typing import Any, Self

import aiosqlite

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


_SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS media_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    username TEXT NOT NULL,
    media_type TEXT NOT NULL CHECK (media_type IN ('movie', 'tv')),
    title TEXT NOT NULL,
    external_id INTEGER NOT NULL,
    arr_id INTEGER,
    size_gb REAL NOT NULL DEFAULT 0.0,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    poster_url TEXT,
    season_number INTEGER,
    season_mode TEXT,
    first_episode_notified INTEGER NOT NULL DEFAULT 0,
    baseline_season_number INTEGER,
    tracked_season_number INTEGER
);

CREATE INDEX IF NOT EXISTS idx_media_requests_user_created
    ON media_requests (user_id, created_at);

CREATE INDEX IF NOT EXISTS idx_media_requests_media_external
    ON media_requests (media_type, external_id);

CREATE INDEX IF NOT EXISTS idx_media_requests_status
    ON media_requests (status);

CREATE TABLE IF NOT EXISTS pending_approvals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    action_type TEXT NOT NULL CHECK (action_type IN ('request', 'delete')),
    status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'denied', 'cancelled')),
    requester_id INTEGER NOT NULL,
    requester_name TEXT NOT NULL,
    media_type TEXT NOT NULL CHECK (media_type IN ('movie', 'tv')),
    title TEXT NOT NULL,
    external_id INTEGER NOT NULL,
    arr_id INTEGER,
    size_gb REAL NOT NULL DEFAULT 0.0,
    request_id INTEGER REFERENCES media_requests(id) ON DELETE SET NULL,
    message_id INTEGER,
    channel_id INTEGER,
    decided_by INTEGER,
    decided_at TEXT,
    created_at TEXT NOT NULL,
    season_number INTEGER,
    season_mode TEXT
);

CREATE INDEX IF NOT EXISTS idx_pending_approvals_status
    ON pending_approvals (status, created_at);

CREATE TABLE IF NOT EXISTS media_reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    reporter_id INTEGER NOT NULL,
    reporter_name TEXT NOT NULL,
    media_type TEXT NOT NULL CHECK (media_type IN ('movie', 'tv')),
    title TEXT NOT NULL,
    external_id INTEGER NOT NULL,
    arr_id INTEGER,
    issue TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('open', 'resolved')),
    message_id INTEGER,
    channel_id INTEGER,
    resolved_by INTEGER,
    resolution_note TEXT,
    resolved_at TEXT,
    created_at TEXT NOT NULL,
    season_number INTEGER,
    season_mode TEXT
);

CREATE INDEX IF NOT EXISTS idx_media_reports_status
    ON media_reports (status, created_at);
"""


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    if now.tzinfo is None:
        return now.replace(tzinfo=UTC)
    return now.astimezone(UTC)


def _format_dt(dt: datetime) -> str:
    return _utc_now(dt).strftime(_UTC_FORMAT)


def _parse_dt(raw: str) -> datetime:
    return datetime.strptime(raw, _UTC_FORMAT).replace(tzinfo=UTC)


def _validate_media_type(media_type: str) -> str:
    normalized = media_type.strip().lower()
    if normalized not in VALID_MEDIA_TYPES:
        raise ValueError(f"media_type must be 'movie' or 'tv', got {media_type!r}.")
    return normalized


def _validate_season_fields(
    season_mode: str | None, season_number: int | None
) -> tuple[str | None, int | None]:
    if season_mode is None and season_number is None:
        return None, None
    resolved_mode = season_mode
    if resolved_mode is None and season_number is not None:
        resolved_mode = "season"
    if resolved_mode == "future":
        if season_number is not None:
            raise ValueError("season_number must be None when season_mode is 'future'.")
        return "future", None
    if resolved_mode == "season":
        if (
            season_number is None
            or isinstance(season_number, bool)
            or season_number < 0
        ):
            raise ValueError(
                "season_number must be a non-negative integer when season_mode is 'season'."
            )
        return "season", season_number
    raise ValueError(
        f"season_mode must be 'season', 'future', or None, got {season_mode!r}."
    )


def _row_to_request(row: aiosqlite.Row) -> MediaRequest:
    return MediaRequest(
        id=row["id"],
        user_id=row["user_id"],
        username=row["username"],
        media_type=row["media_type"],
        title=row["title"],
        external_id=row["external_id"],
        arr_id=row["arr_id"],
        size_gb=float(row["size_gb"]),
        status=RequestStatus(row["status"]),
        created_at=_parse_dt(row["created_at"]),
        updated_at=_parse_dt(row["updated_at"]),
        poster_url=row["poster_url"],
        season_number=row["season_number"],
        season_mode=row["season_mode"],
        first_episode_notified=bool(row["first_episode_notified"]),
        baseline_season_number=row["baseline_season_number"],
        tracked_season_number=row["tracked_season_number"],
    )


def _row_to_approval(row: aiosqlite.Row) -> PendingApproval:
    decided_at = _parse_dt(row["decided_at"]) if row["decided_at"] else None
    return PendingApproval(
        id=row["id"],
        action_type=ApprovalActionType(row["action_type"]),
        status=ApprovalStatus(row["status"]),
        requester_id=row["requester_id"],
        requester_name=row["requester_name"],
        media_type=row["media_type"],
        title=row["title"],
        external_id=row["external_id"],
        arr_id=row["arr_id"],
        size_gb=float(row["size_gb"]),
        request_id=row["request_id"],
        message_id=row["message_id"],
        channel_id=row["channel_id"],
        decided_by=row["decided_by"],
        decided_at=decided_at,
        created_at=_parse_dt(row["created_at"]),
        season_number=row["season_number"],
        season_mode=row["season_mode"],
    )


def _row_to_report(row: aiosqlite.Row) -> MediaReport:
    resolved_at = _parse_dt(row["resolved_at"]) if row["resolved_at"] else None
    return MediaReport(
        id=row["id"],
        reporter_id=row["reporter_id"],
        reporter_name=row["reporter_name"],
        media_type=row["media_type"],
        title=row["title"],
        external_id=row["external_id"],
        arr_id=row["arr_id"],
        issue=row["issue"],
        status=ReportStatus(row["status"]),
        message_id=row["message_id"],
        channel_id=row["channel_id"],
        resolved_by=row["resolved_by"],
        resolution_note=row["resolution_note"],
        resolved_at=resolved_at,
        created_at=_parse_dt(row["created_at"]),
        season_number=row["season_number"],
        season_mode=row["season_mode"],
    )


class Database:
    """Async SQLite repository managing requests, approvals, and user quotas."""

    def __init__(self, path: str | Path | None = None) -> None:
        if path is None:
            from arrbot.config import DEFAULT_DB_FILENAME, default_config_dir

            resolved = default_config_dir() / DEFAULT_DB_FILENAME
        else:
            resolved = path
        self._path = str(resolved)
        self._conn: aiosqlite.Connection | None = None

    async def __aenter__(self) -> Self:
        await self.initialize()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    def _require_conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise DatabaseError("Database is not initialized. Call initialize() first.")
        return self._conn

    async def initialize(self) -> None:
        """Open the SQLite connection and ensure schema tables/indexes exist."""
        if self._conn is not None:
            return
        if self._path != ":memory:":
            Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(self._path)
        conn.row_factory = aiosqlite.Row
        await conn.executescript(_SCHEMA_SQL)
        await self._ensure_columns(
            conn,
            "media_requests",
            (
                ("poster_url", "TEXT"),
                ("season_number", "INTEGER"),
                ("season_mode", "TEXT"),
                ("first_episode_notified", "INTEGER NOT NULL DEFAULT 0"),
                ("baseline_season_number", "INTEGER"),
                ("tracked_season_number", "INTEGER"),
            ),
        )
        await self._ensure_columns(
            conn,
            "pending_approvals",
            (
                ("season_number", "INTEGER"),
                ("season_mode", "TEXT"),
            ),
        )
        await self._ensure_columns(
            conn,
            "media_reports",
            (
                ("season_number", "INTEGER"),
                ("season_mode", "TEXT"),
            ),
        )
        await conn.commit()
        self._conn = conn

    @staticmethod
    async def _ensure_columns(
        conn: aiosqlite.Connection,
        table: str,
        columns: Sequence[tuple[str, str]],
    ) -> None:
        async with conn.execute(f"PRAGMA table_info({table})") as cursor:
            existing = {row["name"] for row in await cursor.fetchall()}
        for col_name, col_def in columns:
            if col_name not in existing:
                await conn.execute(
                    f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def}"
                )

    async def close(self) -> None:
        """Close the underlying SQLite connection if open."""
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def create_request(
        self,
        *,
        user_id: int,
        username: str,
        media_type: str,
        title: str,
        external_id: int,
        arr_id: int | None = None,
        size_gb: float = 0.0,
        status: RequestStatus | str = RequestStatus.PENDING_APPROVAL,
        created_at: datetime | None = None,
        poster_url: str | None = None,
        season_number: int | None = None,
        season_mode: str | None = None,
        baseline_season_number: int | None = None,
        first_episode_notified: bool = False,
    ) -> MediaRequest:
        """Insert and return a new media request record."""
        if size_gb < 0:
            raise ValueError("size_gb cannot be negative.")
        conn = self._require_conn()
        normalized_type = _validate_media_type(media_type)
        resolved_mode, resolved_season = _validate_season_fields(
            season_mode, season_number
        )
        resolved_status = RequestStatus(status)
        timestamp = _format_dt(_utc_now(created_at))

        cursor = await conn.execute(
            """
            INSERT INTO media_requests (
                user_id, username, media_type, title, external_id,
                arr_id, size_gb, status, created_at, updated_at, poster_url,
                season_number, season_mode, first_episode_notified,
                baseline_season_number, tracked_season_number
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
            """,
            (
                user_id,
                username,
                normalized_type,
                title,
                external_id,
                arr_id,
                float(size_gb),
                resolved_status.value,
                timestamp,
                timestamp,
                poster_url,
                resolved_season,
                resolved_mode,
                1 if first_episode_notified else 0,
                baseline_season_number,
            ),
        )
        await conn.commit()
        assert cursor.lastrowid is not None
        created = await self.get_request(cursor.lastrowid)
        assert created is not None
        return created

    async def get_request(self, request_id: int) -> MediaRequest | None:
        """Fetch a single media request by primary key."""
        conn = self._require_conn()
        async with conn.execute(
            "SELECT * FROM media_requests WHERE id = ?", (request_id,)
        ) as cursor:
            row = await cursor.fetchone()
        return _row_to_request(row) if row is not None else None

    @staticmethod
    def _active_request_where(
        *,
        media_type: str,
        external_id: int,
        user_id: int | None = None,
        statuses: Sequence[RequestStatus] | None = None,
        season_mode: str | None = None,
        season_number: int | None = None,
    ) -> tuple[str, list[Any]]:
        normalized_type = _validate_media_type(media_type)
        resolved_mode, resolved_season = _validate_season_fields(
            season_mode, season_number
        )
        target_statuses = (
            tuple(statuses) if statuses is not None else ACTIVE_REQUEST_STATUSES
        )
        if not target_statuses:
            raise ValueError("statuses cannot be empty.")
        placeholders = ", ".join("?" for _ in target_statuses)
        clauses = [
            "media_type = ?",
            "external_id = ?",
            f"status IN ({placeholders})",
        ]
        params: list[Any] = [
            normalized_type,
            external_id,
            *(RequestStatus(s).value for s in target_statuses),
        ]
        if user_id is not None:
            clauses.append("user_id = ?")
            params.append(user_id)
        if resolved_mode == "future":
            clauses.append("season_mode = ?")
            params.append("future")
        elif resolved_mode == "season":
            clauses.append("season_mode = ?")
            clauses.append("season_number = ?")
            params.extend(["season", resolved_season])
        return " AND ".join(clauses), params

    async def find_active_request(
        self,
        *,
        media_type: str,
        external_id: int,
        user_id: int | None = None,
        statuses: Sequence[RequestStatus] | None = None,
        season_mode: str | None = None,
        season_number: int | None = None,
    ) -> MediaRequest | None:
        """Return the latest active (non-terminal) request for a media item."""
        conn = self._require_conn()
        where_sql, params = self._active_request_where(
            media_type=media_type,
            external_id=external_id,
            user_id=user_id,
            statuses=statuses,
            season_mode=season_mode,
            season_number=season_number,
        )
        async with conn.execute(
            f"""
            SELECT * FROM media_requests
            WHERE {where_sql}
            ORDER BY created_at DESC, id DESC
            LIMIT 1
            """,
            params,
        ) as cursor:
            row = await cursor.fetchone()
        return _row_to_request(row) if row is not None else None

    async def find_active_requests(
        self,
        *,
        media_type: str,
        external_id: int,
        user_id: int | None = None,
        statuses: Sequence[RequestStatus] | None = None,
        season_mode: str | None = None,
        season_number: int | None = None,
    ) -> list[MediaRequest]:
        """Return all active requests for a media item ordered oldest-first."""
        conn = self._require_conn()
        where_sql, params = self._active_request_where(
            media_type=media_type,
            external_id=external_id,
            user_id=user_id,
            statuses=statuses,
            season_mode=season_mode,
            season_number=season_number,
        )
        async with conn.execute(
            f"""
            SELECT * FROM media_requests
            WHERE {where_sql}
            ORDER BY created_at ASC, id ASC
            """,
            params,
        ) as cursor:
            rows = await cursor.fetchall()
        return [_row_to_request(row) for row in rows]

    async def update_active_requests_status(
        self,
        *,
        media_type: str,
        external_id: int,
        status: RequestStatus | str,
        from_statuses: Sequence[RequestStatus] | None = None,
        updated_at: datetime | None = None,
        season_mode: str | None = None,
        season_number: int | None = None,
    ) -> int:
        """Update status for all matching active requests on a media item."""
        conn = self._require_conn()
        resolved_status = RequestStatus(status)
        timestamp = _format_dt(_utc_now(updated_at))
        where_sql, where_params = self._active_request_where(
            media_type=media_type,
            external_id=external_id,
            statuses=from_statuses,
            season_mode=season_mode,
            season_number=season_number,
        )
        cursor = await conn.execute(
            f"UPDATE media_requests SET status = ?, updated_at = ? WHERE {where_sql}",
            [resolved_status.value, timestamp, *where_params],
        )
        await conn.commit()
        return cursor.rowcount

    async def mark_season_requests_deleted(
        self,
        *,
        media_type: str,
        external_id: int,
        season_number: int,
        from_statuses: Sequence[RequestStatus] | None = None,
        updated_at: datetime | None = None,
    ) -> int:
        """Mark season-scoped and resolved future-season requests as deleted."""
        conn = self._require_conn()
        normalized_type = _validate_media_type(media_type)
        if season_number < 0:
            raise ValueError("season_number cannot be negative.")
        target_statuses = (
            tuple(from_statuses)
            if from_statuses is not None
            else DELETABLE_REQUEST_STATUSES
        )
        if not target_statuses:
            raise ValueError("from_statuses cannot be empty.")
        placeholders = ", ".join("?" for _ in target_statuses)
        timestamp = _format_dt(_utc_now(updated_at))
        cursor = await conn.execute(
            f"""
            UPDATE media_requests
            SET status = ?, updated_at = ?
            WHERE media_type = ?
              AND external_id = ?
              AND status IN ({placeholders})
              AND (
                  (season_mode = 'season' AND season_number = ?)
                  OR (season_mode = 'future' AND tracked_season_number = ?)
              )
            """,
            [
                RequestStatus.DELETED.value,
                timestamp,
                normalized_type,
                external_id,
                *(RequestStatus(s).value for s in target_statuses),
                season_number,
                season_number,
            ],
        )
        await conn.commit()
        return cursor.rowcount

    async def list_requests(
        self,
        *,
        user_id: int | None = None,
        status: RequestStatus | str | None = None,
        exclude_statuses: Sequence[RequestStatus | str] | None = None,
        media_type: str | None = None,
        limit: int | None = 50,
    ) -> list[MediaRequest]:
        """List media requests filtered by optional user, status, excluded statuses, and media type."""
        if limit is not None and limit <= 0:
            raise ValueError("limit must be positive.")
        conn = self._require_conn()
        clauses: list[str] = []
        params: list[Any] = []

        if user_id is not None:
            clauses.append("user_id = ?")
            params.append(user_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(RequestStatus(status).value)
        if exclude_statuses:
            excluded = [RequestStatus(s).value for s in exclude_statuses]
            placeholders = ", ".join("?" for _ in excluded)
            clauses.append(f"status NOT IN ({placeholders})")
            params.extend(excluded)
        if media_type is not None:
            clauses.append("media_type = ?")
            params.append(_validate_media_type(media_type))

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        limit_sql = ""
        if limit is not None:
            limit_sql = " LIMIT ?"
            params.append(limit)
        async with conn.execute(
            f"SELECT * FROM media_requests {where} ORDER BY created_at DESC, id DESC{limit_sql}",
            params,
        ) as cursor:
            rows = await cursor.fetchall()
        return [_row_to_request(row) for row in rows]

    async def update_request_status(
        self,
        request_id: int,
        status: RequestStatus | str,
        *,
        arr_id: int | None = None,
        size_gb: float | None = None,
        updated_at: datetime | None = None,
        first_episode_notified: bool | None = None,
        tracked_season_number: int | None = None,
    ) -> MediaRequest | None:
        """Update a media request's status and optional tracking metadata."""
        if size_gb is not None and size_gb < 0:
            raise ValueError("size_gb cannot be negative.")
        conn = self._require_conn()
        resolved_status = RequestStatus(status)
        timestamp = _format_dt(_utc_now(updated_at))

        updates = ["status = ?", "updated_at = ?"]
        params: list[Any] = [resolved_status.value, timestamp]
        if arr_id is not None:
            updates.append("arr_id = ?")
            params.append(arr_id)
        if size_gb is not None:
            updates.append("size_gb = ?")
            params.append(float(size_gb))
        if first_episode_notified is not None:
            updates.append("first_episode_notified = ?")
            params.append(1 if first_episode_notified else 0)
        if tracked_season_number is not None:
            updates.append("tracked_season_number = ?")
            params.append(tracked_season_number)

        params.append(request_id)
        cursor = await conn.execute(
            f"UPDATE media_requests SET {', '.join(updates)} WHERE id = ?",
            params,
        )
        await conn.commit()
        if cursor.rowcount == 0:
            return None
        return await self.get_request(request_id)

    async def delete_request(self, request_id: int) -> bool:
        """Remove a media request record by ID. Returns True if a row was deleted."""
        conn = self._require_conn()
        cursor = await conn.execute(
            "DELETE FROM media_requests WHERE id = ?", (request_id,)
        )
        await conn.commit()
        return cursor.rowcount > 0

    async def create_approval(
        self,
        *,
        action_type: ApprovalActionType | str,
        requester_id: int,
        requester_name: str,
        media_type: str,
        title: str,
        external_id: int,
        arr_id: int | None = None,
        size_gb: float = 0.0,
        request_id: int | None = None,
        message_id: int | None = None,
        channel_id: int | None = None,
        created_at: datetime | None = None,
        season_number: int | None = None,
        season_mode: str | None = None,
    ) -> PendingApproval:
        """Create a new pending admin approval action."""
        if size_gb < 0:
            raise ValueError("size_gb cannot be negative.")
        conn = self._require_conn()
        resolved_action = ApprovalActionType(action_type)
        normalized_type = _validate_media_type(media_type)
        resolved_mode, resolved_season = _validate_season_fields(
            season_mode, season_number
        )
        timestamp = _format_dt(_utc_now(created_at))

        cursor = await conn.execute(
            """
            INSERT INTO pending_approvals (
                action_type, status, requester_id, requester_name, media_type,
                title, external_id, arr_id, size_gb, request_id,
                message_id, channel_id, created_at, season_number, season_mode
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                resolved_action.value,
                ApprovalStatus.PENDING.value,
                requester_id,
                requester_name,
                normalized_type,
                title,
                external_id,
                arr_id,
                float(size_gb),
                request_id,
                message_id,
                channel_id,
                timestamp,
                resolved_season,
                resolved_mode,
            ),
        )
        await conn.commit()
        assert cursor.lastrowid is not None
        created = await self.get_approval(cursor.lastrowid)
        assert created is not None
        return created

    async def get_approval(self, approval_id: int) -> PendingApproval | None:
        """Fetch a single approval record by ID."""
        conn = self._require_conn()
        async with conn.execute(
            "SELECT * FROM pending_approvals WHERE id = ?", (approval_id,)
        ) as cursor:
            row = await cursor.fetchone()
        return _row_to_approval(row) if row is not None else None

    async def set_approval_message(
        self, approval_id: int, *, message_id: int, channel_id: int
    ) -> PendingApproval | None:
        """Attach Discord message/channel IDs to an existing approval record."""
        conn = self._require_conn()
        cursor = await conn.execute(
            "UPDATE pending_approvals SET message_id = ?, channel_id = ? WHERE id = ?",
            (message_id, channel_id, approval_id),
        )
        await conn.commit()
        if cursor.rowcount == 0:
            return None
        return await self.get_approval(approval_id)

    async def list_pending_approvals(
        self, *, action_type: ApprovalActionType | str | None = None
    ) -> list[PendingApproval]:
        """List all unresolved (pending) approval actions oldest-first."""
        conn = self._require_conn()
        clauses = ["status = ?"]
        params: list[Any] = [ApprovalStatus.PENDING.value]
        if action_type is not None:
            clauses.append("action_type = ?")
            params.append(ApprovalActionType(action_type).value)

        async with conn.execute(
            f"""
            SELECT * FROM pending_approvals
            WHERE {" AND ".join(clauses)}
            ORDER BY created_at ASC, id ASC
            """,
            params,
        ) as cursor:
            rows = await cursor.fetchall()
        return [_row_to_approval(row) for row in rows]

    async def resolve_approval(
        self,
        approval_id: int,
        *,
        decision: ApprovalStatus | str,
        decided_by: int,
        decided_at: datetime | None = None,
    ) -> PendingApproval | None:
        """Resolve a pending approval as approved, denied, or cancelled."""
        resolved_decision = ApprovalStatus(decision)
        if resolved_decision == ApprovalStatus.PENDING:
            raise ValueError("Approval decision cannot be 'pending'.")

        conn = self._require_conn()
        existing = await self.get_approval(approval_id)
        if existing is None:
            return None
        if existing.status != ApprovalStatus.PENDING:
            raise DatabaseError(
                f"Approval {approval_id} is already resolved with status '{existing.status.value}'."
            )

        timestamp = _format_dt(_utc_now(decided_at))
        await conn.execute(
            """
            UPDATE pending_approvals
            SET status = ?, decided_by = ?, decided_at = ?
            WHERE id = ? AND status = ?
            """,
            (
                resolved_decision.value,
                decided_by,
                timestamp,
                approval_id,
                ApprovalStatus.PENDING.value,
            ),
        )
        await conn.commit()
        return await self.get_approval(approval_id)

    async def create_report(
        self,
        *,
        reporter_id: int,
        reporter_name: str,
        media_type: str,
        title: str,
        external_id: int,
        issue: str,
        arr_id: int | None = None,
        message_id: int | None = None,
        channel_id: int | None = None,
        created_at: datetime | None = None,
        season_number: int | None = None,
        season_mode: str | None = None,
    ) -> MediaReport:
        """Create and persist an open media issue report."""
        normalized_type = _validate_media_type(media_type)
        cleaned_issue = issue.strip()
        if not cleaned_issue:
            raise ValueError("Report issue description cannot be empty.")
        resolved_mode, resolved_season = _validate_season_fields(
            season_mode, season_number
        )

        conn = self._require_conn()
        timestamp = _format_dt(_utc_now(created_at))
        cursor = await conn.execute(
            """
            INSERT INTO media_reports (
                reporter_id, reporter_name, media_type, title, external_id,
                arr_id, issue, status, message_id, channel_id, created_at,
                season_number, season_mode
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                reporter_id,
                reporter_name,
                normalized_type,
                title,
                external_id,
                arr_id,
                cleaned_issue,
                ReportStatus.OPEN.value,
                message_id,
                channel_id,
                timestamp,
                resolved_season,
                resolved_mode,
            ),
        )
        await conn.commit()
        assert cursor.lastrowid is not None
        created = await self.get_report(cursor.lastrowid)
        assert created is not None
        return created

    async def get_report(self, report_id: int) -> MediaReport | None:
        """Fetch a single media report by ID."""
        conn = self._require_conn()
        async with conn.execute(
            "SELECT * FROM media_reports WHERE id = ?", (report_id,)
        ) as cursor:
            row = await cursor.fetchone()
        return _row_to_report(row) if row is not None else None

    async def set_report_message(
        self, report_id: int, *, message_id: int, channel_id: int
    ) -> MediaReport | None:
        """Attach Discord message/channel IDs to an existing media report."""
        conn = self._require_conn()
        cursor = await conn.execute(
            "UPDATE media_reports SET message_id = ?, channel_id = ? WHERE id = ?",
            (message_id, channel_id, report_id),
        )
        await conn.commit()
        if cursor.rowcount == 0:
            return None
        return await self.get_report(report_id)

    async def list_reports(
        self, *, status: ReportStatus | str | None = None
    ) -> list[MediaReport]:
        """List media reports ordered oldest-first, optionally filtered by status."""
        conn = self._require_conn()
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(ReportStatus(status).value)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        async with conn.execute(
            f"""
            SELECT * FROM media_reports
            {where_sql}
            ORDER BY created_at ASC, id ASC
            """,
            params,
        ) as cursor:
            rows = await cursor.fetchall()
        return [_row_to_report(row) for row in rows]

    async def resolve_report(
        self,
        report_id: int,
        *,
        resolved_by: int,
        resolution_note: str | None = None,
        resolved_at: datetime | None = None,
    ) -> MediaReport | None:
        """Mark an open media report as resolved with an optional admin note."""
        conn = self._require_conn()
        existing = await self.get_report(report_id)
        if existing is None:
            return None
        if existing.status != ReportStatus.OPEN:
            raise DatabaseError(
                f"Report {report_id} is already resolved with status '{existing.status.value}'."
            )

        cleaned_note = resolution_note.strip() if resolution_note else None
        if cleaned_note == "":
            cleaned_note = None
        timestamp = _format_dt(_utc_now(resolved_at))
        await conn.execute(
            """
            UPDATE media_reports
            SET status = ?, resolved_by = ?, resolution_note = ?, resolved_at = ?
            WHERE id = ? AND status = ?
            """,
            (
                ReportStatus.RESOLVED.value,
                resolved_by,
                cleaned_note,
                timestamp,
                report_id,
                ReportStatus.OPEN.value,
            ),
        )
        await conn.commit()
        return await self.get_report(report_id)

    @staticmethod
    def _normalize_window_days(window_days: int | None) -> int | None:
        """Normalize quota window_days (-1 or None disables the rolling time cutoff)."""
        if window_days is None or window_days == -1:
            return None
        if isinstance(window_days, bool) or window_days <= 0:
            raise ValueError("window_days must be a positive integer or -1.")
        return window_days

    @classmethod
    def _build_quota_filter(
        cls,
        *,
        user_id: int | None,
        window_days: int | None,
        now: datetime | None,
    ) -> tuple[str, list[Any], int | None]:
        """Build the WHERE clause, bound params, and normalized window for quota queries."""
        effective_window = cls._normalize_window_days(window_days)
        excluded_placeholders = ", ".join("?" for _ in NON_QUOTA_STATUSES)
        clauses: list[str] = []
        params: list[Any] = []
        if user_id is not None:
            clauses.append("user_id = ?")
            params.append(user_id)
        if effective_window is not None:
            cutoff = _format_dt(_utc_now(now) - timedelta(days=effective_window))
            clauses.append("created_at >= ?")
            params.append(cutoff)
        clauses.append(f"status NOT IN ({excluded_placeholders})")
        params.extend(s.value for s in NON_QUOTA_STATUSES)
        return " AND ".join(clauses), params, effective_window

    async def get_user_quota_usage(
        self,
        user_id: int,
        *,
        window_days: int | None = None,
        now: datetime | None = None,
    ) -> UserQuotaUsage:
        """Compute request count and cumulative GB for one user.

        When window_days is -1 or None, counts all requests not in NON_QUOTA_STATUSES.
        """
        where_sql, params, effective_window = self._build_quota_filter(
            user_id=user_id, window_days=window_days, now=now
        )
        conn = self._require_conn()

        async with conn.execute(
            f"""
            SELECT
                COUNT(*) AS request_count,
                COALESCE(SUM(size_gb), 0.0) AS total_gb
            FROM media_requests
            WHERE {where_sql}
            """,
            params,
        ) as cursor:
            row = await cursor.fetchone()

        assert row is not None
        return UserQuotaUsage(
            user_id=user_id,
            request_count=int(row["request_count"]),
            total_gb=float(row["total_gb"]),
            window_days=effective_window,
        )

    async def get_oldest_counted_request(
        self,
        user_id: int,
        *,
        window_days: int | None = None,
        now: datetime | None = None,
    ) -> MediaRequest | None:
        """Return the oldest request counting toward a user's quota."""
        where_sql, params, _ = self._build_quota_filter(
            user_id=user_id, window_days=window_days, now=now
        )
        conn = self._require_conn()

        async with conn.execute(
            f"""
            SELECT * FROM media_requests
            WHERE {where_sql}
            ORDER BY created_at ASC, id ASC
            LIMIT 1
            """,
            params,
        ) as cursor:
            row = await cursor.fetchone()
        return _row_to_request(row) if row is not None else None

    async def get_all_user_request_counts(
        self,
        *,
        window_days: int | None = None,
        now: datetime | None = None,
    ) -> list[UserQuotaUsage]:
        """Return per-user request counts and GB totals, optionally scoped to a window."""
        where_sql, params, effective_window = self._build_quota_filter(
            user_id=None, window_days=window_days, now=now
        )
        conn = self._require_conn()

        async with conn.execute(
            f"""
            SELECT
                user_id,
                COUNT(*) AS request_count,
                COALESCE(SUM(size_gb), 0.0) AS total_gb
            FROM media_requests
            WHERE {where_sql}
            GROUP BY user_id
            ORDER BY request_count DESC, total_gb DESC, user_id ASC
            """,
            params,
        ) as cursor:
            rows = await cursor.fetchall()

        return [
            UserQuotaUsage(
                user_id=int(row["user_id"]),
                request_count=int(row["request_count"]),
                total_gb=float(row["total_gb"]),
                window_days=effective_window,
            )
            for row in rows
        ]
