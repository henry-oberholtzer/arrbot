"""Pending admin approval persistence queries for Database."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from arrbot.db.base import DatabaseBase
from arrbot.db.models import (
    ApprovalActionType,
    ApprovalStatus,
    DatabaseError,
    PendingApproval,
)
from arrbot.db.schema import (
    _format_dt,
    _row_to_approval,
    _utc_now,
    _validate_media_type,
    _validate_season_fields,
)


class ApprovalsMixin(DatabaseBase):
    """CRUD and resolution methods for the ``pending_approvals`` table."""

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
