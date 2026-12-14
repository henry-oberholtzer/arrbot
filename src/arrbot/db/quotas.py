"""Rolling-window quota aggregation queries for Database."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from arrbot.db.base import DatabaseBase
from arrbot.db.models import (
    ACTIVE_REQUEST_STATUSES,
    NON_QUOTA_STATUSES,
    RequestStatus,
    UserQuotaUsage,
)
from arrbot.db.schema import (
    _format_dt,
    _parse_dt,
    _utc_now,
    _validate_media_type,
    _validate_season_fields,
)


class QuotaQueriesMixin(DatabaseBase):
    """User quota usage and deletion-history queries."""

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
        table_alias: str | None = None,
    ) -> tuple[str, list[Any], int | None]:
        """Build the WHERE clause, bound params, and normalized window for quota queries."""
        effective_window = cls._normalize_window_days(window_days)
        prefix = f"{table_alias}." if table_alias else ""
        excluded_placeholders = ", ".join("?" for _ in NON_QUOTA_STATUSES)
        clauses: list[str] = []
        params: list[Any] = []
        if user_id is not None:
            clauses.append(f"{prefix}user_id = ?")
            params.append(user_id)
        if effective_window is not None:
            cutoff = _format_dt(_utc_now(now) - timedelta(days=effective_window))
            clauses.append(f"{prefix}created_at >= ?")
            params.append(cutoff)
        clauses.append(f"{prefix}status NOT IN ({excluded_placeholders})")
        params.extend(s.value for s in NON_QUOTA_STATUSES)
        return " AND ".join(clauses), params, effective_window

    @staticmethod
    def _item_weights_cte() -> tuple[str, list[Any]]:
        """Return CTE SQL and params counting distinct quota-counted users per item."""
        excluded_placeholders = ", ".join("?" for _ in NON_QUOTA_STATUSES)
        cte_sql = f"""
        WITH item_weights AS (
            SELECT
                media_type,
                external_id,
                COALESCE(season_mode, '') AS item_season_mode,
                COALESCE(season_number, -1) AS item_season_number,
                COUNT(DISTINCT user_id) AS distinct_users
            FROM media_requests
            WHERE status NOT IN ({excluded_placeholders})
            GROUP BY
                media_type,
                external_id,
                COALESCE(season_mode, ''),
                COALESCE(season_number, -1)
        )
        """
        return cte_sql, [s.value for s in NON_QUOTA_STATUSES]

    async def get_item_distinct_user_count(
        self,
        *,
        media_type: str,
        external_id: int,
        season_mode: str | None = None,
        season_number: int | None = None,
        exclude_user_id: int | None = None,
    ) -> int:
        """Return the count of distinct users with quota-counted requests on an item."""
        normalized_type = _validate_media_type(media_type)
        resolved_mode, resolved_season = _validate_season_fields(
            season_mode, season_number
        )
        excluded_placeholders = ", ".join("?" for _ in NON_QUOTA_STATUSES)
        clauses = [
            "media_type = ?",
            "external_id = ?",
            "COALESCE(season_mode, '') = ?",
            "COALESCE(season_number, -1) = ?",
            f"status NOT IN ({excluded_placeholders})",
        ]
        params: list[Any] = [
            normalized_type,
            external_id,
            resolved_mode or "",
            resolved_season if resolved_season is not None else -1,
            *(s.value for s in NON_QUOTA_STATUSES),
        ]
        if exclude_user_id is not None:
            clauses.append("user_id != ?")
            params.append(exclude_user_id)

        conn = self._require_conn()
        async with conn.execute(
            f"""
            SELECT COUNT(DISTINCT user_id) AS distinct_users
            FROM media_requests
            WHERE {" AND ".join(clauses)}
            """,
            params,
        ) as cursor:
            row = await cursor.fetchone()

        assert row is not None
        return int(row["distinct_users"])

    @classmethod
    def _build_usage_query(
        cls,
        *,
        user_id: int | None,
        window_days: int | None,
        now: datetime | None,
        weighted: bool,
    ) -> tuple[str, list[Any], int | None]:
        """Build SQL query, params, and normalized window for single- or all-user usage."""
        group_by_user = user_id is None
        if weighted:
            cte_sql, cte_params = cls._item_weights_cte()
            where_sql, where_params, effective_window = cls._build_quota_filter(
                user_id=user_id, window_days=window_days, now=now, table_alias="mr"
            )
            select_user = (
                "mr.user_id AS user_id,\n                " if group_by_user else ""
            )
            group_order = (
                "GROUP BY mr.user_id\n            ORDER BY request_count DESC, total_gb DESC, mr.user_id ASC"
                if group_by_user
                else ""
            )
            sql = f"""
            {cte_sql}
            SELECT
                {select_user}COALESCE(SUM(1.0 / w.distinct_users), 0.0) AS request_count,
                COALESCE(SUM(mr.size_gb * 1.0 / w.distinct_users), 0.0) AS total_gb
            FROM media_requests AS mr
            JOIN item_weights AS w
              ON w.media_type = mr.media_type
             AND w.external_id = mr.external_id
             AND w.item_season_mode = COALESCE(mr.season_mode, '')
             AND w.item_season_number = COALESCE(mr.season_number, -1)
            WHERE {where_sql}
            {group_order}
            """
            return sql, [*cte_params, *where_params], effective_window

        where_sql, params, effective_window = cls._build_quota_filter(
            user_id=user_id, window_days=window_days, now=now
        )
        select_user = "user_id,\n                " if group_by_user else ""
        group_order = (
            "GROUP BY user_id\n            ORDER BY request_count DESC, total_gb DESC, user_id ASC"
            if group_by_user
            else ""
        )
        sql = f"""
        SELECT
            {select_user}COUNT(*) AS request_count,
            COALESCE(SUM(size_gb), 0.0) AS total_gb
        FROM media_requests
        WHERE {where_sql}
        {group_order}
        """
        return sql, params, effective_window

    async def get_user_quota_usage(
        self,
        user_id: int,
        *,
        window_days: int | None = None,
        now: datetime | None = None,
        weighted: bool = False,
    ) -> UserQuotaUsage:
        """Compute request count and cumulative GB for one user.

        When window_days is -1 or None, counts all requests not in NON_QUOTA_STATUSES.
        When weighted is True, each request's count and GB are divided by the number
        of distinct users with quota-counted requests on that item.
        """
        sql, params, effective_window = self._build_usage_query(
            user_id=user_id, window_days=window_days, now=now, weighted=weighted
        )
        conn = self._require_conn()

        async with conn.execute(sql, params) as cursor:
            row = await cursor.fetchone()

        assert row is not None
        request_count: float = (
            float(row["request_count"]) if weighted else int(row["request_count"])
        )
        return UserQuotaUsage(
            user_id=user_id,
            request_count=request_count,
            total_gb=float(row["total_gb"]),
            window_days=effective_window,
        )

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
        weighted: bool = False,
    ) -> list[UserQuotaUsage]:
        """Return per-user request counts and GB totals, optionally scoped to a window."""
        sql, params, effective_window = self._build_usage_query(
            user_id=None, window_days=window_days, now=now, weighted=weighted
        )
        conn = self._require_conn()

        async with conn.execute(sql, params) as cursor:
            rows = await cursor.fetchall()

        return [
            UserQuotaUsage(
                user_id=int(row["user_id"]),
                request_count=(
                    float(row["request_count"])
                    if weighted
                    else int(row["request_count"])
                ),
                total_gb=float(row["total_gb"]),
                window_days=effective_window,
            )
            for row in rows
        ]

    async def get_other_requesters_counts(
        self,
        user_id: int,
    ) -> dict[tuple[str, int, str | None, int | None], int]:
        """Return counts of distinct other users with quota-counted requests per item."""
        excluded_placeholders = ", ".join("?" for _ in NON_QUOTA_STATUSES)
        excluded_values = [s.value for s in NON_QUOTA_STATUSES]
        conn = self._require_conn()
        async with conn.execute(
            f"""
            SELECT
                mr.media_type,
                mr.external_id,
                mr.season_mode,
                mr.season_number,
                COUNT(DISTINCT mr.user_id) AS other_users
            FROM media_requests AS mr
            WHERE mr.user_id != ?
              AND mr.status NOT IN ({excluded_placeholders})
              AND EXISTS (
                  SELECT 1
                  FROM media_requests AS target
                  WHERE target.user_id = ?
                    AND target.media_type = mr.media_type
                    AND target.external_id = mr.external_id
                    AND COALESCE(target.season_mode, '') = COALESCE(mr.season_mode, '')
                    AND COALESCE(target.season_number, -1) = COALESCE(mr.season_number, -1)
              )
            GROUP BY
                mr.media_type,
                mr.external_id,
                COALESCE(mr.season_mode, ''),
                COALESCE(mr.season_number, -1)
            """,
            [user_id, *excluded_values, user_id],
        ) as cursor:
            rows = await cursor.fetchall()

        return {
            (
                str(row["media_type"]),
                int(row["external_id"]),
                row["season_mode"],
                row["season_number"],
            ): int(row["other_users"])
            for row in rows
        }
