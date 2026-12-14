"""Media issue report persistence queries for Database."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from arrbot.db.base import DatabaseBase
from arrbot.db.models import DatabaseError, MediaReport, ReportStatus
from arrbot.db.schema import (
    _format_dt,
    _row_to_report,
    _utc_now,
    _validate_media_type,
    _validate_season_fields,
)


class ReportsMixin(DatabaseBase):
    """CRUD and resolution methods for the ``media_reports`` table."""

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
