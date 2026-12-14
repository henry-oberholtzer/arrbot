"""Rolling-window quota aggregation queries for Database."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from arrbot.db.base import DatabaseBase
from arrbot.db.models import (
    ACTIVE_REQUEST_STATUSES,
    NON_QUOTA_STATUSES,
    MediaRequest,
    RequestStatus,
    UserQuotaUsage,
)
from arrbot.db.schema import _format_dt, _parse_dt, _row_to_request, _utc_now


class QuotaQueriesMixin(DatabaseBase):
    """User quota usage and oldest-counted request queries."""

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

    async def has_deleted_request_since_last_request(self, user_id: int) -> bool:
        """Return True if the user deleted a request after their latest active request."""
        conn = self._require_conn()
        active_placeholders = ", ".join("?" for _ in ACTIVE_REQUEST_STATUSES)
        async with conn.execute(
            f"""
            SELECT created_at
            FROM media_requests
            WHERE user_id = ?
              AND status IN ({active_placeholders})
            ORDER BY created_at DESC, id DESC
            LIMIT 1
            """,
            [user_id, *(s.value for s in ACTIVE_REQUEST_STATUSES)],
        ) as cursor:
            last_req_row = await cursor.fetchone()

        if last_req_row is None:
            return True

        deleted_statuses = (
            RequestStatus.DELETED.value,
            RequestStatus.PENDING_DELETION.value,
        )
        async with conn.execute(
            """
            SELECT COALESCE(deleted_at, updated_at) AS deleted_ts
            FROM media_requests
            WHERE user_id = ?
              AND status IN (?, ?)
            ORDER BY deleted_ts DESC, id DESC
            LIMIT 1
            """,
            (user_id, *deleted_statuses),
        ) as cursor:
            last_del_row = await cursor.fetchone()

        if last_del_row is None:
            return False

        return _parse_dt(last_del_row["deleted_ts"]) > _parse_dt(
            last_req_row["created_at"]
        )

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
