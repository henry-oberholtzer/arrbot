"""Quota-slot eviction and incomplete-request removal handlers for ArrBot."""

from __future__ import annotations

import discord

from arrbot.arr_service import MediaSearchResult, SeasonSelection
from arrbot.bot.base import ArrBotBase
from arrbot.bot.constants import (
    INCOMPLETE_REQUEST_STATUSES,
    REQUEST_DISMISS_AFTER_SECONDS,
)
from arrbot.bot.messaging import _edit_or_send, _send_interaction_message
from arrbot.db import (
    NON_QUOTA_STATUSES,
    ApprovalActionType,
    ApprovalStatus,
    MediaRequest,
    PendingApproval,
    RequestStatus,
)
from arrbot.logger import log_media_deletion, log_media_request
from arrbot.permissions import is_admin
from arrbot.views import IncompleteRequestSelectView


class RequestRemovalMixin(ArrBotBase):
    """Handles removing incomplete requests and freeing quota slots by removing oldest requests."""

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

    async def _release_season_from_arr(self, request: MediaRequest) -> None:
        """Cancel queue item and unmonitor a season when other seasons remain active."""
        season = self._request_season_selection(request)  # type: ignore[attr-defined]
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

    async def _remove_oldest_request(
        self, interaction: discord.Interaction, request: MediaRequest
    ) -> str:
        """Remove or nominate an oldest request for deletion, freeing the user's quota slot."""
        display_title = self._format_title_with_season(
            request.title,
            season_mode=request.season_mode,
            season_number=request.season_number,
        )
        if request.status == RequestStatus.PENDING_APPROVAL:
            await self.db.update_request_status(request.id, RequestStatus.CANCELLED)
            await self._cancel_pending_approvals_for_request(
                request.id, cancelled_by=interaction.user.id
            )
            log_media_request(
                user_id=interaction.user.id,
                username=str(interaction.user),
                media_type=request.media_type,
                title=display_title,
                external_id=request.external_id,
                status="cancelled",
            )
            return f"Cancelled your oldest pending request **{display_title}**."

        if await self._has_other_arr_requests(request):
            await self._release_season_from_arr(request)
            await self.db.update_request_status(request.id, RequestStatus.RETAINED)
            log_media_request(
                user_id=interaction.user.id,
                username=str(interaction.user),
                media_type=request.media_type,
                title=display_title,
                external_id=request.external_id,
                status="retained",
            )
            return (
                f"Released your oldest request **{display_title}** "
                f"(kept for other requester(s))."
            )

        if not await self._has_other_arr_requests(request):
            queue_item = await self.arr.find_in_queue(
                request.media_type,
                arr_id=request.arr_id,
                external_id=request.external_id,
            )
            if queue_item is not None:
                await self.arr.remove_from_queue(
                    request.media_type, queue_item.queue_id, remove_from_client=True
                )

        arr_id = request.arr_id
        if arr_id is None:
            lib_item = await self.arr.find_in_library(
                request.media_type, request.external_id
            )
            if lib_item is not None:
                arr_id = lib_item.arr_id

        if arr_id is not None:
            needs_del_approval = (
                self.config.approvals.require_for_deletions
                and not is_admin(interaction.user, self.config)
            )
            if needs_del_approval:
                approval = await self._nominate_for_deletion_approval(
                    interaction,
                    media_type=request.media_type,
                    title=request.title,
                    external_id=request.external_id,
                    arr_id=arr_id,
                    size_gb=request.size_gb,
                    active_req=request,
                )
                return (
                    f"Nominated your oldest request **{display_title}** for admin deletion "
                    f"(#{approval.id}); you are no longer its owner."
                )

            await self.arr.delete_media(request.media_type, arr_id, delete_files=True)
            await self.db.update_request_status(request.id, RequestStatus.DELETED)
            log_media_deletion(
                user_id=interaction.user.id,
                username=str(interaction.user),
                media_type=request.media_type,
                title=display_title,
                external_id=request.external_id,
                status="deleted",
            )
            return f"Deleted your oldest request **{display_title}**."

        await self.db.update_request_status(request.id, RequestStatus.CANCELLED)
        log_media_request(
            user_id=interaction.user.id,
            username=str(interaction.user),
            media_type=request.media_type,
            title=display_title,
            external_id=request.external_id,
            status="cancelled",
        )
        return f"Removed your oldest request **{display_title}**."

    async def _on_remove_oldest_confirmed(
        self,
        interaction: discord.Interaction,
        *,
        oldest: MediaRequest,
        media_type: str,
        new_result: MediaSearchResult,
        season: SeasonSelection | None = None,
    ) -> None:
        """Remove/nominate the user's oldest request and automatically submit the new one."""
        current = await self.db.get_request(oldest.id)
        if current is None or current.status in NON_QUOTA_STATUSES:
            await _edit_or_send(
                interaction,
                "That request has already been removed or released.",
                view=None,
                delete_after=REQUEST_DISMISS_AFTER_SECONDS,
            )
            return

        removal_note = await self._remove_oldest_request(interaction, current)

        decision = await self.quotas.evaluate_request(
            interaction.user, additional_gb=new_result.estimated_size_gb
        )
        if not decision.allowed:
            await _edit_or_send(
                interaction,
                f"{removal_note}\nHowever, your new request could not be submitted: {decision.reason}",
                view=None,
                delete_after=REQUEST_DISMISS_AFTER_SECONDS,
            )
            return

        submit_msg = await self._submit_or_queue_request(  # type: ignore[attr-defined]
            interaction, media_type=media_type, result=new_result, season=season
        )
        await _edit_or_send(
            interaction,
            f"{removal_note}\n{submit_msg}",
            view=None,
            delete_after=REQUEST_DISMISS_AFTER_SECONDS,
        )

    async def handle_remove_incomplete_command(
        self, interaction: discord.Interaction
    ) -> None:
        """Allow users (or admins) to cancel/remove incomplete requests."""
        if not await self._enforce_request_channel(interaction):
            return

        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)

        target_user_id = (
            None if is_admin(interaction.user, self.config) else interaction.user.id
        )
        all_requests = await self.db.list_requests(user_id=target_user_id, limit=50)
        incomplete = [
            req for req in all_requests if req.status in INCOMPLETE_REQUEST_STATUSES
        ]

        if not incomplete:
            await _send_interaction_message(
                interaction,
                "No incomplete or pending requests found to remove.",
                ephemeral=True,
                delete_after=REQUEST_DISMISS_AFTER_SECONDS,
            )
            return

        view = IncompleteRequestSelectView(
            requester_id=interaction.user.id,
            requests=incomplete,
            on_select=self._on_incomplete_request_selected,
        )
        await _send_interaction_message(
            interaction,
            "Select an incomplete request to cancel and remove:",
            view=view,
            ephemeral=True,
        )

    async def _on_incomplete_request_selected(
        self, interaction: discord.Interaction, request: MediaRequest
    ) -> None:
        """Cancel a selected incomplete request in queue and database."""
        if (
            not is_admin(interaction.user, self.config)
            and request.user_id != interaction.user.id
        ):
            await _edit_or_send(
                interaction,
                "You can only remove your own incomplete requests.",
                view=None,
                delete_after=REQUEST_DISMISS_AFTER_SECONDS,
            )
            return

        display_title = self._format_title_with_season(
            request.title,
            season_mode=request.season_mode,
            season_number=request.season_number,
        )
        if await self._has_other_arr_requests(request):
            await self._release_season_from_arr(request)
        elif not await self._has_other_same_season_requests(request):
            queue_item = await self.arr.find_in_queue(
                request.media_type,
                arr_id=request.arr_id,
                external_id=request.external_id,
            )
            if queue_item is not None:
                await self.arr.remove_from_queue(
                    request.media_type, queue_item.queue_id, remove_from_client=True
                )

        await self.db.update_request_status(request.id, RequestStatus.CANCELLED)

        await self._cancel_pending_approvals_for_request(
            request.id, cancelled_by=interaction.user.id
        )

        log_media_request(
            user_id=interaction.user.id,
            username=str(interaction.user),
            media_type=request.media_type,
            title=display_title,
            external_id=request.external_id,
            status="cancelled",
        )
        await _edit_or_send(
            interaction,
            f"Removed incomplete request **#{request.id} ({display_title})**.",
            view=None,
            delete_after=REQUEST_DISMISS_AFTER_SECONDS,
        )
