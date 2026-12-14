"""Admin approval dispatching, persistence restoration, and decision handling."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import discord

from arrbot.approvals.executor import (
    approval_season,
    execute_approved_action,
    find_lookup_payload,
)
from arrbot.approvals.view import ApprovalView, build_approval_embed
from arrbot.arr_service import ArrService, SeasonSelection, format_season_label
from arrbot.config import AppConfig
from arrbot.db import (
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
        return await find_lookup_payload(self.arr, approval)

    @staticmethod
    def _approval_season(approval: PendingApproval) -> SeasonSelection | None:
        return approval_season(approval)

    async def _execute_approved_action(
        self, approval: PendingApproval
    ) -> tuple[bool, str]:
        return await execute_approved_action(
            db=self.db, arr=self.arr, approval=approval
        )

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
