"""Approval prompt embed builder and persistent Approve/Deny button view."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import discord

from arrbot.arr_service import format_season_label
from arrbot.db import ApprovalActionType, ApprovalStatus, PendingApproval

if TYPE_CHECKING:
    from arrbot.approvals.workflow import ApprovalWorkflow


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
