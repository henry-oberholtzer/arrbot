"""SQLite schema definition, migrations, validation, and row mappers."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

import aiosqlite

from arrbot.db.models import (
    _UTC_FORMAT,
    VALID_MEDIA_TYPES,
    ApprovalActionType,
    ApprovalStatus,
    MediaReport,
    MediaRequest,
    PendingApproval,
    ReportStatus,
    RequestStatus,
)

SCHEMA_SQL = """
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
    tracked_season_number INTEGER,
    deleted_at TEXT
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
        deleted_at=_parse_dt(row["deleted_at"]) if row["deleted_at"] else None,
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


async def ensure_columns(
    conn: aiosqlite.Connection,
    table: str,
    columns: Sequence[tuple[str, str]],
) -> None:
    """Idempotently add missing columns to an existing SQLite table."""
    async with conn.execute(f"PRAGMA table_info({table})") as cursor:
        existing = {row["name"] for row in await cursor.fetchall()}
    for col_name, col_def in columns:
        if col_name not in existing:
            await conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def}")


async def ensure_schema(conn: aiosqlite.Connection) -> None:
    """Apply schema DDL and idempotent additive column migrations."""
    await conn.executescript(SCHEMA_SQL)
    await ensure_columns(
        conn,
        "media_requests",
        (
            ("poster_url", "TEXT"),
            ("season_number", "INTEGER"),
            ("season_mode", "TEXT"),
            ("first_episode_notified", "INTEGER NOT NULL DEFAULT 0"),
            ("baseline_season_number", "INTEGER"),
            ("tracked_season_number", "INTEGER"),
            ("deleted_at", "TEXT"),
        ),
    )
    await ensure_columns(
        conn,
        "pending_approvals",
        (
            ("season_number", "INTEGER"),
            ("season_mode", "TEXT"),
        ),
    )
    await ensure_columns(
        conn,
        "media_reports",
        (
            ("season_number", "INTEGER"),
            ("season_mode", "TEXT"),
        ),
    )
    await conn.execute(
        """
        UPDATE media_requests
        SET status = ?, deleted_at = COALESCE(deleted_at, updated_at)
        WHERE status = 'retained'
        """,
        (RequestStatus.DELETED.value,),
    )
    await conn.commit()
