"""Media request persistence queries for Database."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from arrbot.db.base import DatabaseBase
from arrbot.db.models import (
    ACTIVE_REQUEST_STATUSES,
    DELETABLE_REQUEST_STATUSES,
    MediaRequest,
    RequestStatus,
)
from arrbot.db.schema import (
    _format_dt,
    _row_to_request,
    _utc_now,
    _validate_media_type,
    _validate_season_fields,
)


class RequestsMixin(DatabaseBase):
    """CRUD and lookup methods for the ``media_requests`` table."""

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
        deleted_at = (
            timestamp
            if resolved_status
            in (RequestStatus.DELETED, RequestStatus.PENDING_DELETION)
            else None
        )

        cursor = await conn.execute(
            """
            INSERT INTO media_requests (
                user_id, username, media_type, title, external_id,
                arr_id, size_gb, status, created_at, updated_at, poster_url,
                season_number, season_mode, first_episode_notified,
                baseline_season_number, tracked_season_number, deleted_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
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
                deleted_at,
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
        updates = ["status = ?", "updated_at = ?"]
        params: list[Any] = [resolved_status.value, timestamp]
        if resolved_status in (RequestStatus.DELETED, RequestStatus.PENDING_DELETION):
            updates.append("deleted_at = COALESCE(deleted_at, ?)")
            params.append(timestamp)
        elif resolved_status in ACTIVE_REQUEST_STATUSES:
            updates.append("deleted_at = NULL")
        cursor = await conn.execute(
            f"UPDATE media_requests SET {', '.join(updates)} WHERE {where_sql}",
            [*params, *where_params],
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
            SET status = ?, updated_at = ?, deleted_at = COALESCE(deleted_at, ?)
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
        if resolved_status in (RequestStatus.DELETED, RequestStatus.PENDING_DELETION):
            updates.append("deleted_at = COALESCE(deleted_at, ?)")
            params.append(timestamp)
        elif resolved_status in ACTIVE_REQUEST_STATUSES:
            updates.append("deleted_at = NULL")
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

    async def propagate_item_update(
        self,
        *,
        media_type: str,
        external_id: int,
        status: RequestStatus | str | None = None,
        from_statuses: Sequence[RequestStatus],
        arr_id: int | None = None,
        size_gb: float | None = None,
        updated_at: datetime | None = None,
        first_episode_notified: bool | None = None,
        tracked_season_number: int | None = None,
        season_mode: str | None = None,
        season_number: int | None = None,
        target_future_season: int | None = None,
        only_unnotified_first_episode: bool = False,
        fallback_request_id: int | None = None,
    ) -> list[MediaRequest]:
        """Propagate status and tracking metadata across all matching item requests."""
        if size_gb is not None and size_gb < 0:
            raise ValueError("size_gb cannot be negative.")
        if not from_statuses:
            raise ValueError("from_statuses cannot be empty.")

        conn = self._require_conn()
        normalized_type = _validate_media_type(media_type)
        resolved_mode, resolved_season = _validate_season_fields(
            season_mode, season_number
        )
        resolved_status = RequestStatus(status) if status is not None else None
        timestamp = _format_dt(_utc_now(updated_at))

        placeholders = ", ".join("?" for _ in from_statuses)
        where_clauses: list[str] = [f"status IN ({placeholders})"]
        where_params: list[Any] = [RequestStatus(s).value for s in from_statuses]

        if external_id > 0:
            where_clauses.append("media_type = ?")
            where_clauses.append("external_id = ?")
            where_params.extend([normalized_type, external_id])
            if resolved_mode == "future":
                where_clauses.append("season_mode = ?")
                where_params.append("future")
                if target_future_season is not None:
                    where_clauses.append(
                        "(baseline_season_number IS NULL OR baseline_season_number < ?)"
                    )
                    where_params.append(target_future_season)
            elif resolved_mode == "season":
                where_clauses.append("season_mode = ?")
                where_clauses.append("season_number = ?")
                where_params.extend(["season", resolved_season])
            else:
                where_clauses.append("season_mode IS NULL")
        elif fallback_request_id is not None:
            where_clauses.append("id = ?")
            where_params.append(fallback_request_id)
        else:
            return []

        if only_unnotified_first_episode:
            where_clauses.append("first_episode_notified = 0")

        where_sql = " AND ".join(where_clauses)
        async with conn.execute(
            f"SELECT id FROM media_requests WHERE {where_sql} ORDER BY created_at ASC, id ASC",
            where_params,
        ) as cursor:
            target_ids = [int(row["id"]) for row in await cursor.fetchall()]

        if not target_ids:
            return []

        updates = ["updated_at = ?"]
        set_params: list[Any] = [timestamp]
        if resolved_status is not None:
            updates.append("status = ?")
            set_params.append(resolved_status.value)
            if resolved_status in (
                RequestStatus.DELETED,
                RequestStatus.PENDING_DELETION,
            ):
                updates.append("deleted_at = COALESCE(deleted_at, ?)")
                set_params.append(timestamp)
            elif resolved_status in ACTIVE_REQUEST_STATUSES:
                updates.append("deleted_at = NULL")
        if arr_id is not None:
            updates.append("arr_id = ?")
            set_params.append(arr_id)
        if size_gb is not None and size_gb > 0:
            updates.append("size_gb = CASE WHEN size_gb = 0 THEN ? ELSE size_gb END")
            set_params.append(float(size_gb))
        if first_episode_notified is not None:
            updates.append("first_episode_notified = ?")
            set_params.append(1 if first_episode_notified else 0)
        if tracked_season_number is not None:
            updates.append("tracked_season_number = ?")
            set_params.append(tracked_season_number)

        id_placeholders = ", ".join("?" for _ in target_ids)
        await conn.execute(
            f"UPDATE media_requests SET {', '.join(updates)} WHERE id IN ({id_placeholders})",
            [*set_params, *target_ids],
        )
        await conn.commit()

        async with conn.execute(
            f"SELECT * FROM media_requests WHERE id IN ({id_placeholders}) ORDER BY created_at ASC, id ASC",
            target_ids,
        ) as cursor:
            rows = await cursor.fetchall()
        return [_row_to_request(row) for row in rows]

    async def transfer_request_ownership(
        self,
        request_id: int,
        *,
        new_user_id: int,
        new_username: str,
        status: RequestStatus | str = RequestStatus.COMPLETED,
        updated_at: datetime | None = None,
    ) -> MediaRequest | None:
        """Transfer a request to a new owner, restoring status and clearing deleted_at."""
        if new_user_id <= 0:
            raise ValueError("new_user_id must be positive.")
        conn = self._require_conn()
        resolved_status = RequestStatus(status)
        timestamp = _format_dt(_utc_now(updated_at))
        deleted_at = (
            timestamp
            if resolved_status
            in (RequestStatus.DELETED, RequestStatus.PENDING_DELETION)
            else None
        )
        cursor = await conn.execute(
            """
            UPDATE media_requests
            SET user_id = ?, username = ?, status = ?, updated_at = ?, deleted_at = ?
            WHERE id = ?
            """,
            (
                new_user_id,
                new_username,
                resolved_status.value,
                timestamp,
                deleted_at,
                request_id,
            ),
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
