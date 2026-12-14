"""Admin approval workflow, persistent button views, and user outcome notifications."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import discord

from arrbot.arr_service import (
    ArrService,
    ArrServiceError,
    DuplicateMediaError,
    SeasonSelection,
    format_season_label,
)
from arrbot.config import AppConfig
from arrbot.db import (
    DELETABLE_REQUEST_STATUSES,
    ApprovalActionType,
    ApprovalStatus,
    Database,
    DatabaseError,
    PendingApproval,
    RequestStatus,
)
from arrbot.discord_notify import notify_user, resolve_channel, resolve_user
from arrbot.logger import get_logger, log_api_error, log_approval_decision
from arrbot.permissions import is_admin

if TYPE_CHECKING:
    from discord.ext import commands


def build_approval_embed(
    approval: PendingApproval,
    *,
    resolved_by: Any | None = None,
    outcome_note: str | None = None,
) -> discord.Embed:
    """Create a Discord embed summarizing a pending or resolved approval."""
    action_label = (
        "Media Request"
        if approval.action_type == ApprovalActionType.REQUEST
        else "Media Deletion"
    )
    if approval.status == ApprovalStatus.PENDING:
        color = discord.Color.gold()
        status_label = "Pending Approval"
    elif approval.status == ApprovalStatus.APPROVED:
        color = discord.Color.green()
        status_label = "Approved"
    elif approval.status == ApprovalStatus.DENIED:
        color = discord.Color.red()
        status_label = "Denied"
    else:
        color = discord.Color.light_grey()
        status_label = approval.status.value.title()

    embed = discord.Embed(
        title=f"{action_label} #{approval.id} — {status_label}",
        color=color,
    )
    embed.add_field(name="Title", value=approval.title, inline=True)
    embed.add_field(name="Type", value=approval.media_type.upper(), inline=True)
    season_label = format_season_label(approval.season_mode, approval.season_number)
    if season_label is not None:
        embed.add_field(name="Season", value=season_label, inline=True)
    embed.add_field(
        name="Requester",
        value=f"{approval.requester_name} (<@{approval.requester_id}>)",
        inline=True,
    )
    if approval.size_gb > 0:
        embed.add_field(
            name="Est. Size", value=f"{approval.size_gb:.1f} GB", inline=True
        )
    if resolved_by is not None:
        embed.add_field(name="Reviewed By", value=str(resolved_by), inline=True)
    if outcome_note:
        embed.add_field(name="Outcome", value=outcome_note, inline=False)
    return embed


class ApprovalView(discord.ui.View):
    """Persistent Discord button view for approving or denying a pending action."""

    def __init__(
        self,
        *,
        approval_id: int,
        workflow: ApprovalWorkflow,
    ) -> None:
        super().__init__(timeout=None)
        self.approval_id = approval_id
        self.workflow = workflow

        approve_btn: discord.ui.Button[ApprovalView] = discord.ui.Button(
            label="Approve",
            style=discord.ButtonStyle.success,
            custom_id=f"arrbot:approval:{approval_id}:approve",
        )
        approve_btn.callback = self._on_approve

        deny_btn: discord.ui.Button[ApprovalView] = discord.ui.Button(
            label="Deny",
            style=discord.ButtonStyle.danger,
            custom_id=f"arrbot:approval:{approval_id}:deny",
        )
        deny_btn.callback = self._on_deny

        self.approve_button = approve_btn
        self.deny_button = deny_btn
        self.add_item(approve_btn)
        self.add_item(deny_btn)

    def disable_all(self) -> None:
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True

    async def _on_approve(self, interaction: discord.Interaction) -> None:
        await self.workflow.handle_decision(
            interaction,
            approval_id=self.approval_id,
            decision=ApprovalStatus.APPROVED,
            view=self,
        )

    async def _on_deny(self, interaction: discord.Interaction) -> None:
        await self.workflow.handle_decision(
            interaction,
            approval_id=self.approval_id,
            decision=ApprovalStatus.DENIED,
            view=self,
        )


class ApprovalWorkflow:
    """Coordinates dispatching, persistence, execution, and notifications for approvals."""

    def __init__(
        self,
        *,
        bot: commands.Bot,
        config: AppConfig,
        db: Database,
        arr: ArrService,
    ) -> None:
        self.bot = bot
        self.config = config
        self.db = db
        self.arr = arr
        self._log = get_logger("approvals")

    def _candidate_channel_ids(self, approval: PendingApproval) -> tuple[int, ...]:
        """Return ordered Discord channel IDs to try for this approval's action type."""
        if approval.action_type == ApprovalActionType.DELETE:
            raw = (
                self.config.discord.deletion_request_channel_id,
                self.config.discord.alerts_channel_id,
            )
        else:
            raw = (self.config.discord.notification_channel_id,)
        return tuple(dict.fromkeys(cid for cid in raw if cid is not None))

    async def dispatch(self, approval: PendingApproval) -> None:
        """Send an approval prompt with Approve/Deny buttons to admins."""
        embed = build_approval_embed(approval)
        view = ApprovalView(approval_id=approval.id, workflow=self)
        self.bot.add_view(view)

        mentions = " ".join(f"<@&{rid}>" for rid in self.config.discord.admin_role_ids)
        if not mentions:
            mentions = " ".join(
                f"<@{uid}>" for uid in self.config.discord.admin_user_ids
            )

        for channel_id in self._candidate_channel_ids(approval):
            channel = await resolve_channel(self.bot, channel_id)
            if channel is None:
                continue
            try:
                msg = await channel.send(
                    content=mentions or None,
                    embed=embed,
                    view=view,
                )
                await self.db.set_approval_message(
                    approval.id, message_id=msg.id, channel_id=channel.id
                )
                return
            except discord.DiscordException as exc:
                log_api_error(
                    service="discord",
                    operation="send_approval_prompt",
                    error=exc,
                    context=f"approval_id={approval.id} channel_id={channel_id}",
                )

        for admin_id in self.config.discord.admin_user_ids:
            admin_user = await resolve_user(self.bot, admin_id)
            if admin_user is None:
                continue
            try:
                msg = await admin_user.send(embed=embed, view=view)
                await self.db.set_approval_message(
                    approval.id,
                    message_id=msg.id,
                    channel_id=getattr(msg.channel, "id", admin_id),
                )
            except discord.DiscordException as exc:
                log_api_error(
                    service="discord",
                    operation="send_admin_dm",
                    error=exc,
                    user_id=admin_id,
                )

    async def restore_pending_views(self) -> int:
        """Re-register persistent ApprovalView handlers for unresolved approvals on startup."""
        pending_list = await self.db.list_pending_approvals()
        for pending in pending_list:
            view = ApprovalView(approval_id=pending.id, workflow=self)
            if pending.message_id is not None:
                self.bot.add_view(view, message_id=pending.message_id)
            else:
                self.bot.add_view(view)
        self._log.info("Restored %d pending approval view(s)", len(pending_list))
        return len(pending_list)

    async def _find_lookup_payload(self, approval: PendingApproval) -> dict[str, Any]:
        """Find full lookup metadata for Radarr/Sonarr or build a minimal fallback payload."""
        try:
            results = await self.arr.search(
                approval.media_type, approval.title, limit=10
            )
            for res in results:
                if res.external_id == approval.external_id:
                    return res.raw
        except ArrServiceError:
            pass
        id_key = "tmdbId" if approval.media_type == "movie" else "tvdbId"
        return {id_key: approval.external_id, "title": approval.title}

    @staticmethod
    def _approval_season(approval: PendingApproval) -> SeasonSelection | None:
        if approval.media_type != "tv":
            return None
        if approval.season_mode == "future":
            return SeasonSelection(future_seasons=True)
        if approval.season_number is not None:
            return SeasonSelection(season_number=approval.season_number)
        return None

    async def _execute_approved_action(
        self, approval: PendingApproval
    ) -> tuple[bool, str]:
        """Run the approved Radarr/Sonarr operation and update request tracking."""
        if approval.action_type == ApprovalActionType.REQUEST:
            service_name = "Radarr" if approval.media_type == "movie" else "Sonarr"
            season = self._approval_season(approval)
            dup = (
                await self.arr.check_duplicate(
                    approval.media_type, approval.external_id, season=season
                )
                if season is not None
                else await self.arr.check_duplicate(
                    approval.media_type, approval.external_id
                )
            )
            title_with_season = (
                f"{approval.title} ({season.label})"
                if season is not None
                else approval.title
            )
            if dup.library_item is not None:
                if season is not None:
                    season_completed = False
                    if not season.future_seasons and season.season_number is not None:
                        s_info = dup.library_item.get_season(season.season_number)
                        season_completed = s_info is not None and s_info.is_completed
                    if season_completed:
                        if approval.request_id is not None:
                            await self.db.update_request_status(
                                approval.request_id,
                                RequestStatus.COMPLETED,
                                arr_id=dup.library_item.arr_id,
                            )
                        return (
                            True,
                            f"**{dup.library_item.title} ({season.label})** is already available in the library.",
                        )

                    if dup.queue_item is not None:
                        await self.arr.tag_requester(
                            approval.media_type,
                            dup.library_item.arr_id,
                            approval.requester_id,
                        )
                        if approval.request_id is not None:
                            await self.db.update_request_status(
                                approval.request_id,
                                RequestStatus.DOWNLOADING,
                                arr_id=dup.library_item.arr_id,
                            )
                        return (
                            True,
                            f"Linked **{dup.library_item.title} ({season.label})** to active download on {service_name}.",
                        )

                    try:
                        await self.arr.request_series_season(
                            dup.library_item.arr_id,
                            season,
                            requester_id=approval.requester_id,
                        )
                    except ArrServiceError as exc:
                        if approval.request_id is not None:
                            await self.db.update_request_status(
                                approval.request_id, RequestStatus.FAILED
                            )
                        return (
                            False,
                            f"Failed to request season on {exc.service}: {exc}",
                        )
                    if approval.request_id is not None:
                        await self.db.update_request_status(
                            approval.request_id,
                            RequestStatus.PENDING,
                            arr_id=dup.library_item.arr_id,
                        )
                    return (
                        True,
                        f"Requested **{dup.library_item.title} ({season.label})** on {service_name}.",
                    )

                if dup.library_item.has_file:
                    if approval.request_id is not None:
                        await self.db.update_request_status(
                            approval.request_id,
                            RequestStatus.COMPLETED,
                            arr_id=dup.library_item.arr_id,
                        )
                    return (
                        True,
                        f"**{dup.library_item.title}** is already available in the library.",
                    )

                if dup.queue_item is None:
                    try:
                        await self.arr.tag_requester(
                            approval.media_type,
                            dup.library_item.arr_id,
                            approval.requester_id,
                        )
                        await self.arr.search_existing(
                            approval.media_type, dup.library_item.arr_id
                        )
                    except ArrServiceError as exc:
                        if approval.request_id is not None:
                            await self.db.update_request_status(
                                approval.request_id, RequestStatus.FAILED
                            )
                        return False, f"Failed to search {exc.service}: {exc}"
                    if approval.request_id is not None:
                        await self.db.update_request_status(
                            approval.request_id,
                            RequestStatus.PENDING,
                            arr_id=dup.library_item.arr_id,
                        )
                    return (
                        True,
                        f"Triggered search for **{dup.library_item.title}** on {service_name}.",
                    )

                await self.arr.tag_requester(
                    approval.media_type,
                    dup.library_item.arr_id,
                    approval.requester_id,
                )
                if approval.request_id is not None:
                    await self.db.update_request_status(
                        approval.request_id,
                        RequestStatus.DOWNLOADING,
                        arr_id=dup.library_item.arr_id,
                    )
                return (
                    True,
                    f"Linked **{dup.library_item.title}** to active download on {service_name}.",
                )

            if dup.queue_item is not None:
                if dup.queue_item.arr_id is not None:
                    await self.arr.tag_requester(
                        approval.media_type,
                        dup.queue_item.arr_id,
                        approval.requester_id,
                    )
                if approval.request_id is not None:
                    await self.db.update_request_status(
                        approval.request_id,
                        RequestStatus.DOWNLOADING,
                        arr_id=dup.queue_item.arr_id,
                    )
                return (
                    True,
                    f"Linked **{title_with_season}** to active download on {service_name}.",
                )

            payload = await self._find_lookup_payload(approval)
            try:
                if season is not None:
                    added = await self.arr.add_media(
                        approval.media_type,
                        payload,
                        season=season,
                        requester_id=approval.requester_id,
                    )
                else:
                    added = await self.arr.add_media(
                        approval.media_type,
                        payload,
                        requester_id=approval.requester_id,
                    )
            except DuplicateMediaError as exc:
                if approval.request_id is not None:
                    await self.db.update_request_status(
                        approval.request_id, RequestStatus.CANCELLED
                    )
                return False, str(exc)
            except ArrServiceError as exc:
                if approval.request_id is not None:
                    await self.db.update_request_status(
                        approval.request_id, RequestStatus.FAILED
                    )
                return False, f"Failed to submit request to {exc.service}: {exc}"

            if approval.request_id is not None:
                await self.db.update_request_status(
                    approval.request_id,
                    RequestStatus.PENDING,
                    arr_id=added.arr_id,
                )
            return (
                True,
                f"Submitted **{added.title}**{f' ({season.label})' if season else ''} to {service_name}.",
            )

        # ApprovalActionType.DELETE
        season_label = format_season_label(approval.season_mode, approval.season_number)
        display_title = (
            f"{approval.title} ({season_label})" if season_label else approval.title
        )
        arr_id = approval.arr_id
        if arr_id is None:
            existing = await self.arr.find_in_library(
                approval.media_type, approval.external_id
            )
            if existing is None:
                return False, f"**{display_title}** was not found in the library."
            arr_id = existing.arr_id

        is_season_delete = (
            approval.media_type == "tv"
            and approval.season_mode == "season"
            and approval.season_number is not None
        )
        if is_season_delete:
            assert approval.season_number is not None
            try:
                series_deleted = await self.arr.delete_series_season(
                    arr_id, approval.season_number
                )
            except ArrServiceError as exc:
                return False, f"Failed to delete from {exc.service}: {exc}"

            if approval.request_id is not None:
                await self.db.update_request_status(
                    approval.request_id, RequestStatus.DELETED
                )
            if series_deleted:
                await self.db.update_active_requests_status(
                    media_type=approval.media_type,
                    external_id=approval.external_id,
                    status=RequestStatus.DELETED,
                    from_statuses=DELETABLE_REQUEST_STATUSES,
                )
                return (
                    True,
                    f"Deleted **{display_title}** and removed **{approval.title}** from Sonarr.",
                )

            await self.db.mark_season_requests_deleted(
                media_type=approval.media_type,
                external_id=approval.external_id,
                season_number=approval.season_number,
            )
            return True, f"Deleted **{display_title}** from Sonarr."

        try:
            await self.arr.delete_media(approval.media_type, arr_id, delete_files=True)
        except ArrServiceError as exc:
            return False, f"Failed to delete from {exc.service}: {exc}"

        if approval.request_id is not None:
            await self.db.update_request_status(
                approval.request_id, RequestStatus.DELETED
            )
        await self.db.update_active_requests_status(
            media_type=approval.media_type,
            external_id=approval.external_id,
            status=RequestStatus.DELETED,
            from_statuses=DELETABLE_REQUEST_STATUSES,
        )
        service_name = "Radarr" if approval.media_type == "movie" else "Sonarr"
        return True, f"Deleted **{display_title}** from {service_name}."

    async def _notify_requester(self, approval: PendingApproval, message: str) -> None:
        """Notify the requester of the approval outcome via DM, falling back to channel."""
        await notify_user(
            self.bot,
            self.config,
            approval.requester_id,
            message,
            prefer_channel=False,
        )

    async def handle_decision(
        self,
        interaction: discord.Interaction,
        *,
        approval_id: int,
        decision: ApprovalStatus,
        view: ApprovalView,
    ) -> None:
        """Handle an admin clicking Approve or Deny on an approval prompt."""
        if not is_admin(interaction.user, self.config):
            await interaction.response.send_message(
                "Only designated admins can approve or deny requests.",
                ephemeral=True,
            )
            return

        try:
            resolved = await self.db.resolve_approval(
                approval_id,
                decision=decision,
                decided_by=interaction.user.id,
            )
        except DatabaseError:
            view.disable_all()
            await interaction.response.edit_message(view=view)
            await interaction.followup.send(
                f"Approval #{approval_id} has already been resolved.",
                ephemeral=True,
            )
            return

        if resolved is None:
            view.disable_all()
            await interaction.response.edit_message(view=view)
            await interaction.followup.send(
                f"Approval #{approval_id} was not found.",
                ephemeral=True,
            )
            return

        log_approval_decision(
            admin_id=interaction.user.id,
            admin_name=str(interaction.user),
            action_type=resolved.action_type.value,
            decision=decision.value,
            target_user_id=resolved.requester_id,
            media_type=resolved.media_type,
            title=resolved.title,
            request_id=resolved.request_id,
        )

        season_label = format_season_label(resolved.season_mode, resolved.season_number)
        display_title = (
            f"{resolved.title} ({season_label})" if season_label else resolved.title
        )
        if decision == ApprovalStatus.APPROVED:
            succeeded, outcome_note = await self._execute_approved_action(resolved)
            action_word = "approved" if succeeded else "approved, but execution failed"
            user_message = (
                f"Your {resolved.action_type.value} for **{display_title}** was "
                f"{action_word} by {interaction.user}: {outcome_note}"
            )
        else:
            if resolved.request_id is not None:
                if resolved.action_type == ApprovalActionType.REQUEST:
                    await self.db.update_request_status(
                        resolved.request_id, RequestStatus.REJECTED
                    )
                elif resolved.action_type == ApprovalActionType.DELETE:
                    await self.db.update_request_status(
                        resolved.request_id, RequestStatus.RETAINED
                    )
            outcome_note = f"Denied by {interaction.user}."
            user_message = (
                f"Your {resolved.action_type.value} for **{display_title}** was "
                f"denied by {interaction.user}."
            )

        view.disable_all()
        view.stop()
        updated_embed = build_approval_embed(
            resolved, resolved_by=interaction.user, outcome_note=outcome_note
        )
        await interaction.response.edit_message(
            content=None, embed=updated_embed, view=view
        )
        await self._notify_requester(resolved, user_message)
