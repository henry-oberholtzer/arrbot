"""Shared deletion approval and multi-user/season release helpers for ArrBot."""

from __future__ import annotations

import discord

from arrbot.arr_service import SeasonSelection
from arrbot.bot.base import ArrBotBase
from arrbot.db import (
    ApprovalActionType,
    ApprovalStatus,
    MediaRequest,
    PendingApproval,
    RequestStatus,
)
from arrbot.logger import log_media_deletion


class DeletionHelpersMixin(ArrBotBase):
    """Shared helpers for approval nomination, queue release, and season unmonitoring."""

    async def _cancel_pending_approvals_for_request(
        self, request_id: int, *, cancelled_by: int
    ) -> None:
        """Cancel any unresolved approval rows linked to a request."""
        for pending in await self.db.list_pending_approvals():
            if pending.request_id == request_id:
                await self.db.resolve_approval(
                    pending.id,
                    decision=ApprovalStatus.CANCELLED,
                    decided_by=cancelled_by,
                )

    async def _cancel_pending_approvals_for_media(
        self,
        *,
        media_type: str,
        external_id: int,
        cancelled_by: int,
        season_number: int | None = None,
        future_only: bool = False,
    ) -> None:
        """Cancel unresolved approval rows matching a deleted media item or season."""
        for pending in await self.db.list_pending_approvals():
            if pending.media_type != media_type or pending.external_id != external_id:
                continue
            if future_only and pending.season_mode != "future":
                continue
            if season_number is not None and not (
                pending.season_mode == "season"
                and pending.season_number == season_number
            ):
                continue
            await self.db.resolve_approval(
                pending.id,
                decision=ApprovalStatus.CANCELLED,
                decided_by=cancelled_by,
            )

    async def _nominate_for_deletion_approval(
        self,
        interaction: discord.Interaction,
        *,
        media_type: str,
        title: str,
        external_id: int,
        arr_id: int | None,
        size_gb: float,
        active_req: MediaRequest | None,
        season_number: int | None = None,
        season_mode: str | None = None,
    ) -> PendingApproval:
        """Create a deletion approval request and release owner quota if owner nominated it."""
        approval = await self.db.create_approval(
            action_type=ApprovalActionType.DELETE,
            requester_id=interaction.user.id,
            requester_name=str(interaction.user),
            media_type=media_type,
            title=title,
            external_id=external_id,
            arr_id=arr_id,
            size_gb=size_gb,
            request_id=active_req.id if active_req else None,
            season_number=season_number,
            season_mode=season_mode,
        )
        if active_req is not None and active_req.user_id == interaction.user.id:
            await self.db.update_request_status(
                active_req.id, RequestStatus.PENDING_DELETION
            )
        display_title = self._format_title_with_season(
            title, season_mode=season_mode, season_number=season_number
        )
        log_media_deletion(
            user_id=interaction.user.id,
            username=str(interaction.user),
            media_type=media_type,
            title=display_title,
            external_id=external_id,
            status="pending_approval",
        )
        if self.approval_dispatcher is not None:
            await self.approval_dispatcher(approval)
        return approval

    async def _has_other_arr_requests(self, request: MediaRequest) -> bool:
        """Return True if another active Radarr/Sonarr-backed request exists for this item."""
        others = await self.db.find_active_requests(
            media_type=request.media_type,
            external_id=request.external_id,
            statuses=(
                RequestStatus.APPROVED,
                RequestStatus.PENDING,
                RequestStatus.DOWNLOADING,
                RequestStatus.COMPLETED,
            ),
        )
        return any(other.id != request.id for other in others)

    async def _has_other_same_season_requests(self, request: MediaRequest) -> bool:
        """Return True if another active request exists for the exact same media/season."""
        others = await self.db.find_active_requests(
            media_type=request.media_type,
            external_id=request.external_id,
            statuses=(
                RequestStatus.APPROVED,
                RequestStatus.PENDING,
                RequestStatus.DOWNLOADING,
                RequestStatus.COMPLETED,
            ),
            season_mode=request.season_mode,
            season_number=(
                request.season_number if request.season_mode == "season" else None
            ),
        )
        return any(other.id != request.id for other in others)

    @staticmethod
    def _season_selection_for_request(request: MediaRequest) -> SeasonSelection | None:
        if request.media_type != "tv" or request.season_mode is None:
            return None
        if request.season_mode == "future":
            return SeasonSelection(future_seasons=True)
        if request.season_number is not None:
            return SeasonSelection(season_number=request.season_number)
        return None

    async def _release_season_from_arr(self, request: MediaRequest) -> None:
        """Cancel queue item and unmonitor a season when other seasons remain active."""
        season = self._season_selection_for_request(request)
        season_num = (
            request.season_number
            if request.season_mode == "season"
            else request.tracked_season_number
        )
        if not await self._has_other_same_season_requests(request):
            if request.season_mode != "future" or season_num is not None:
                queue_item = await self.arr.find_in_queue(
                    request.media_type,
                    arr_id=request.arr_id,
                    external_id=request.external_id,
                    season_number=season_num,
                )
                if queue_item is not None:
                    await self.arr.remove_from_queue(
                        request.media_type,
                        queue_item.queue_id,
                        remove_from_client=True,
                    )
            if (
                season is not None
                and request.arr_id is not None
                and hasattr(self.arr, "unmonitor_series_season")
            ):
                await self.arr.unmonitor_series_season(request.arr_id, season)
